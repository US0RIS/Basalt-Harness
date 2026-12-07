"""Inference adapters. Model-agnostic interface; Ollama and OpenAI-compatible backends.

Internal message format (what the orchestrator builds):
    {"role": "system"|"user"|"assistant"|"tool", "content": str,
     "tool_calls": [ToolCall, ...]        # assistant only
     "tool_call_id": str, "name": str}    # tool only
"""
from __future__ import annotations

import json
from contextvars import ContextVar

request_session = ContextVar("request_session", default=None)
request_model = ContextVar("request_model", default=None)
request_thinking = ContextVar("request_thinking", default=None)
request_reasoning = ContextVar("request_reasoning", default=None)   # {"effort": str, "budget_tokens": int} for backends that support them
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Callable, Iterator

from .config import Config, Sampling


# --------------------------------------------------------------------------- types
class BackendError(Exception):
    KINDS = ("connection", "timeout", "oom", "context", "http", "malformed", "cancelled", "model_missing",
             "kv_exhausted", "context_overflow")

    def __init__(self, kind: str, message: str):
        super().__init__(f"[{kind}] {message}")
        self.kind = kind
        self.message = message


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict | None
    raw: str = ""
    parse_error: str | None = None


class StreamIntervals:
    """Bounded online statistics for nonempty streamed text chunks.

    Transport chunks can contain multiple tokens; never label this as exact
    per-token latency. Native engine metrics remain authoritative.
    """
    def __init__(self):
        self.last = None
        self.count = 0
        self.total = 0.0
        self.maximum = 0.0

    def observe(self, now):
        if self.last is not None:
            elapsed = max(0.0, now - self.last)
            self.count += 1
            self.total += elapsed
            self.maximum = max(self.maximum, elapsed)
        self.last = now

    def metrics(self):
        return {"interval_count": self.count,
                "mean_ms": self.total * 1000 / self.count if self.count else None,
                "max_ms": self.maximum * 1000 if self.count else None,
                "source": "client_stream_chunks"}


@dataclass
class GenResult:
    content: str = ""
    thinking: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = ""            # stop | length | tool_calls | cancelled
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    ttft_s: float | None = None
    total_s: float = 0.0
    prefill_tps: float | None = None
    decode_tps: float | None = None
    model: str = ""
    tool_syntax: str | None = None     # native | text
    raw_content: str = ""
    native_metrics: dict = field(default_factory=dict)
    request_id: str | None = None      # server-assigned id (Basalt: X-Request-Id), needed for native answer_now

    @property
    def incomplete(self) -> bool:
        return self.finish_reason in ("length", "cancelled")

    def metrics(self) -> dict:
        return {k: getattr(self, k) for k in (
            "prompt_tokens", "completion_tokens", "ttft_s", "total_s", "prefill_tps", "decode_tps", "finish_reason", "native_metrics")}


@dataclass
class Capabilities:
    reachable: bool = False
    backend: str = ""
    version: str = ""
    model: str = ""
    model_present: bool = False
    models: list[str] = field(default_factory=list)
    tools: bool | None = None
    thinking: bool | None = None
    model_context_length: int | None = None
    exact_tokenizer: bool = False
    notes: list[str] = field(default_factory=list)
    model_info: dict = field(default_factory=dict)
    features: dict = field(default_factory=dict)     # capability negotiation results (see Adapter.features)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


TokenCB = Callable[[str, str], None]   # (channel "content"|"thinking", text)


# --------------------------------------------------------------------------- helpers
THINK_RE = re.compile(r"<think>(.*?)(?:</think>|$)", re.S)
TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|$)", re.S)


def split_think(text: str) -> tuple[str, str]:
    """Separate inline <think> blocks (when backend doesn't split them) from content."""
    if "<think>" not in text and "</think>" not in text:
        return text, ""
    thinking = "\n".join(m.group(1).strip() for m in THINK_RE.finditer(text))
    content = THINK_RE.sub("", text)
    # Some templates open <think> in the prompt, so output starts mid-thought and only closes it.
    if "</think>" in content:
        pre, _, content = content.partition("</think>")
        thinking = (pre.strip() + "\n" + thinking).strip()
    return content.strip(), thinking.strip()


def parse_text_tool_calls(text: str) -> tuple[str, list[ToolCall]]:
    """Parse Qwen/Hermes-style <tool_call>{"name":..,"arguments":{..}}</tool_call> blocks."""
    calls: list[ToolCall] = []
    for m in TOOL_CALL_RE.finditer(text):
        raw = m.group(1).strip()
        tc = ToolCall(id=f"call_{uuid.uuid4().hex[:10]}", name="", arguments=None, raw=raw)
        try:
            obj = json.loads(_strip_fence(raw))
            tc.name = str(obj.get("name", ""))
            args = obj.get("arguments", obj.get("parameters", {}))
            if isinstance(args, str):
                args = json.loads(args)
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
            tc.arguments = args
        except Exception as e:  # malformed: surfaced to the model, never silently dropped
            tc.parse_error = f"could not parse tool call JSON: {e}"
            name_m = re.search(r'"name"\s*:\s*"([^"]+)"', raw)
            tc.name = name_m.group(1) if name_m else ""
        calls.append(tc)
    cleaned = TOOL_CALL_RE.sub("", text).strip()
    return cleaned, calls


_MARKUP_TAIL = re.compile(r"\s*</?(?:parameter|function|tool_call)\b[^\n]{0,3}\s*$")


def repair_tool_arguments(args):
    """Invalid model output (SS9.3): Qwen-style XML tool calls sometimes leak a malformed closing tag such as
    `</parameter;` into a string argument (observed live for empty file contents). Strip a trailing markup fragment
    from top-level string values. Returns (args, notes); notes are shown to the model so the repair is visible."""
    if not isinstance(args, dict):
        return args, []
    out, notes = {}, []
    for k, v in args.items():
        if isinstance(v, str):
            m = _MARKUP_TAIL.search(v)
            if m and (m.start() == 0 or v[:m.start()].endswith(("\n", " ")) or "</parameter" in v[m.start():]):
                fixed = v[:m.start()]
                if v.endswith("\n") and fixed and not fixed.endswith("\n"):
                    fixed += "\n"
                notes.append(f"argument {k!r}: removed leaked tool-call markup {v[m.start():].strip()!r}")
                v = fixed
        out[k] = v
    return out, notes


def _strip_fence(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```\w*\n?", "", s)
        s = re.sub(r"\n?```$", "", s)
    return s


def _classify_http_error(body: str, code: int | None) -> BackendError:
    low = body.lower()
    if "kv pool had no room" in low:
        return BackendError("kv_exhausted", body[:500])   # transient: the engine keeps the conversation; asking again continues it
    if "request exceeds the context window" in low or "leaves no room to answer" in low or "requests are never truncated" in low:
        return BackendError("context_overflow", body[:500])
    if any(k in low for k in ("out of memory", "cudamalloc", "insufficient memory", "failed to allocate")) or re.search(r"oom", low):
        return BackendError("oom", body[:500])
    if ("context" in low and any(k in low for k in ("exceed", "too long", "too large", "overflow"))) or "n_ctx" in low:
        return BackendError("context_overflow", body[:500])
    if "not found" in low and "model" in low:
        return BackendError("model_missing", body[:500])
    return BackendError("http", f"HTTP {code}: {body[:500]}")


class _NoBackendRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url,code,'inference endpoint redirects are refused',headers,fp)


def _request(url: str, payload: dict | None, headers: dict, timeout: float, method: str | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
                                 headers={"Content-Type": "application/json", **headers})
    try:
        return urllib.request.build_opener(_NoBackendRedirect()).open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        try:
            body = e.read(262144).decode("utf-8", "replace")
        except Exception:
            body = str(e)
        raise _classify_http_error(body, e.code) from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, socket.timeout):
            raise BackendError("timeout", str(e.reason)) from None
        raise BackendError("connection", f"{url}: {e.reason}") from None
    except (socket.timeout, TimeoutError) as e:
        raise BackendError("timeout", str(e)) from None


def _get_json(url: str, headers: dict, timeout: float = 10, payload: dict | None = None) -> dict:
    with _request(url, payload, headers, timeout) as r:
        body=r.read(32_000_001)
        if len(body)>32_000_000:raise BackendError("malformed","backend JSON response exceeds size limit")
        return json.loads(body.decode("utf-8"))


class _CancelWatcher:
    """Closes the HTTP response when cancel fires, unblocking reads during long prefill."""

    def __init__(self, resp, cancel: threading.Event | None):
        self.resp, self.cancel = resp, cancel
        self.done = threading.Event()
        self.fired = False
        if cancel is not None:
            threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self.done.is_set():
            if self.cancel.wait(0.2):
                self.fired = True
                try:
                    self.resp.close()
                except Exception:
                    pass
                return

    def stop(self):
        self.done.set()


def _iter_lines(resp, watcher: _CancelWatcher) -> Iterator[str]:
    try:
        for raw in resp:
            yield raw.decode("utf-8", "replace").strip()
    except Exception as e:
        if watcher.fired:
            return
        if isinstance(e, (socket.timeout, TimeoutError)):
            raise BackendError("timeout", "stream read timed out") from None
        raise BackendError("connection", f"stream interrupted: {e}") from None


# --------------------------------------------------------------------------- base
class Adapter:
    name = "base"

    def __init__(self, config: Config):
        self.config = config
        self.caps: Capabilities | None = None

    def probe(self) -> Capabilities:  # pragma: no cover - interface
        raise NotImplementedError

    def chat(self, messages: list[dict], *, tools: list[dict] | None = None, sampling: Sampling | None = None,
             think: bool | None = None, json_schema: dict | None = None, on_token: TokenCB | None = None,
             cancel: threading.Event | None = None, model: str | None = None,
             max_tokens: int | None = None) -> GenResult:  # pragma: no cover
        raise NotImplementedError

    def count_tokens(self, messages: list[dict], tools: list[dict] | None = None) -> int | None:
        """Exact prompt token count including chat template, or None if the backend can't tell us."""
        return None

    def supports_vision(self) -> bool:
        return self.config.vision or bool(self.caps and self.caps.features.get("vision") is True)

    def resource_snapshot(self) -> dict | None:
        """Live capacity/usage snapshot for schedulers, or None when the backend exposes none.
        Backends that implement it return the keys kv_total_tokens, kv_free_tokens, slots_total, slots_busy,
        max_context, vram_used_mb, vram_total_mb, source (field -> provenance string) and ts; unknown values are None."""
        return None

    def loaded_models(self) -> list[dict]:
        return []


# --------------------------------------------------------------------------- ollama
class OllamaAdapter(Adapter):
    name = "ollama"

    def _url(self, path: str) -> str:
        return self.config.base_url.rstrip("/") + path

    def probe(self) -> Capabilities:
        c = Capabilities(backend="ollama", model=self.config.model)
        try:
            c.version = _get_json(self._url("/api/version"), {}).get("version", "")
            c.reachable = True
        except BackendError as e:
            c.notes.append(f"backend unreachable: {e.message}")
            self.caps = c
            return c
        try:
            tags = _get_json(self._url("/api/tags"), {})
            c.models = [m.get("name", "") for m in tags.get("models", [])]
            c.model_present = self.config.model in c.models or f"{self.config.model}:latest" in c.models
        except BackendError as e:
            c.notes.append(f"/api/tags failed: {e.message}")
        if not c.model_present:
            similar = [m for m in c.models if "qwen" in m.lower()]
            c.notes.append(f"model {self.config.model!r} not found. Qwen models present: {similar or 'none'}")
        else:
            try:
                show = _get_json(self._url("/api/show"), {}, payload={"model": self.config.model})
                caps = show.get("capabilities")
                if isinstance(caps, list):
                    c.tools = "tools" in caps
                    c.thinking = "thinking" in caps
                else:
                    c.notes.append("backend did not report capabilities; tool/thinking support unknown")
                c.model_info = {k: v for k, v in (show.get("model_info") or {}).items()
                                if not isinstance(v, list) and len(str(v)) < 200}
                for k, v in c.model_info.items():
                    if k.endswith(".context_length") and isinstance(v, int):
                        c.model_context_length = v
            except BackendError as e:
                c.notes.append(f"/api/show failed: {e.message}")
        if c.model_context_length and self.config.num_ctx > c.model_context_length:
            c.notes.append(f"configured num_ctx {self.config.num_ctx} exceeds model's trained context "
                           f"{c.model_context_length}; quality beyond that is unvalidated (RoPE scaling).")
        c.exact_tokenizer = False
        c.features = {"streaming": True, "cancellation": "client-disconnect", "native_tools": c.tools,
                      "structured_output": "json-schema (format)", "reasoning_channel": c.thinking,
                      "embeddings": "/api/embed", "logprobs": "unknown", "prefix_cache": "automatic (backend-managed)",
                      "speculative_decoding": "not exposed via API", "telemetry": "eval counts/durations, /api/ps VRAM",
                      "multimodal": "images (model-dependent)", "vision": self.config.vision or ("vision" in (caps or []) if "caps" in locals() else False)}
        c.notes.append("Ollama exposes no tokenizer endpoint: pre-send counts are calibrated estimates; "
                       "post-send counts are exact (prompt_eval_count).")
        self.caps = c
        return c

    def loaded_models(self) -> list[dict]:
        try:
            return _get_json(self._url("/api/ps"), {}).get("models", [])
        except BackendError:
            return []

    def _convert(self, messages: list[dict], native: bool) -> list[dict]:
        out = []
        for m in messages:
            role = m["role"]
            if role == "assistant" and m.get("tool_calls"):
                if native:
                    out.append({"role": "assistant", "content": m.get("content", ""),
                                "tool_calls": [{"function": {"name": t.name, "arguments": t.arguments or {}}}
                                               for t in m["tool_calls"]]})
                else:
                    blocks = "\n".join(f"<tool_call>\n{json.dumps({'name': t.name, 'arguments': t.arguments or {}})}\n</tool_call>"
                                       for t in m["tool_calls"])
                    out.append({"role": "assistant", "content": (m.get("content", "") + "\n" + blocks).strip()})
            elif role == "tool":
                if native:
                    out.append({"role": "tool", "content": m["content"], "tool_name": m.get("name", "")})
                else:
                    out.append({"role": "user", "content": f"<tool_response>\n{m['content']}\n</tool_response>"})
            else:
                msg = {"role": role, "content": m.get("content", "")}
                if m.get("images"):            # base64 images for vision models (passed through untouched)
                    msg["images"] = m["images"]
                out.append(msg)
        return out

    def chat(self, messages, *, tools=None, sampling=None, think=None, json_schema=None, on_token=None,
             cancel=None, model=None, max_tokens=None) -> GenResult:
        s = sampling or self.config.sampling
        native = bool(tools)
        opts = {"num_ctx": self.config.num_ctx, "temperature": s.temperature, "top_p": s.top_p, "top_k": s.top_k,
                "min_p": s.min_p, "repeat_penalty": s.repeat_penalty,
                "num_predict": max_tokens or s.max_output_tokens}
        if s.seed is not None:
            opts["seed"] = s.seed
        payload: dict = {"model": model or self.config.model, "messages": self._convert(messages, native),
                         "stream": True, "options": opts}
        use_think = self.config.think if think is None else think
        if self.caps is None or self.caps.thinking is not False:
            payload["think"] = bool(use_think)
        if native:
            payload["tools"] = tools
        if json_schema is not None:
            payload["format"] = json_schema
        res = GenResult(model=payload["model"])
        t0 = time.perf_counter()
        resp = _request(self._url("/api/chat"), payload, {}, self.config.request_timeout_s)
        watcher = _CancelWatcher(resp, cancel)
        content_parts, think_parts = [], []
        intervals = StreamIntervals()
        try:
            for line in _iter_lines(resp, watcher):
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    raise BackendError("malformed", f"non-JSON stream line: {line[:200]}")
                if "error" in obj:
                    raise _classify_http_error(str(obj["error"]), None)
                msg = obj.get("message") or {}
                piece_t = msg.get("thinking") or ""
                piece_c = msg.get("content") or ""
                if piece_t or piece_c:
                    now = time.perf_counter()
                    intervals.observe(now)
                    if res.ttft_s is None:
                        res.ttft_s = now - t0
                if piece_t:
                    think_parts.append(piece_t)
                    if on_token:
                        on_token("thinking", piece_t)
                if piece_c:
                    content_parts.append(piece_c)
                    if on_token:
                        on_token("content", piece_c)
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function", {})
                    args = fn.get("arguments")
                    err = None
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except Exception as e:
                            err, args = f"arguments not valid JSON: {e}", None
                    res.tool_calls.append(ToolCall(id=tc.get("id") or f"call_{uuid.uuid4().hex[:10]}",
                                                   name=fn.get("name", ""), arguments=args,
                                                   raw=json.dumps(fn), parse_error=err))
                if obj.get("done"):
                    res.finish_reason = obj.get("done_reason") or "stop"
                    res.prompt_tokens = obj.get("prompt_eval_count")
                    res.completion_tokens = obj.get("eval_count")
                    load = obj.get("load_duration")
                    if isinstance(load, (int, float)) and not isinstance(load, bool) and load >= 0:
                        res.native_metrics["load_duration_s"] = load / 1e9
                    pd, ed = obj.get("prompt_eval_duration"), obj.get("eval_duration")
                    if pd and res.prompt_tokens:
                        res.prefill_tps = res.prompt_tokens / (pd / 1e9)
                    if ed and res.completion_tokens:
                        res.decode_tps = res.completion_tokens / (ed / 1e9)
        finally:
            watcher.stop()
            try:
                resp.close()
            except Exception:
                pass
        res.total_s = time.perf_counter() - t0
        if watcher.fired:
            res.finish_reason = "cancelled"
        elif not res.finish_reason:
            raise BackendError("malformed", "stream ended without a done message (incomplete generation)")
        res.native_metrics["stream_chunk_latency"] = intervals.metrics()
        _finish(res, "".join(content_parts), "".join(think_parts), native)
        return res


def _finish(res: GenResult, content: str, thinking: str, native: bool) -> None:
    res.raw_content = content
    content, inline_think = split_think(content)
    res.thinking = (thinking + ("\n" + inline_think if inline_think else "")).strip()
    if res.tool_calls:
        res.tool_syntax = "native"
    # Text protocol fallback: also catches models that emit <tool_call> text despite native tools.
    if "<tool_call>" in content:
        content, text_calls = parse_text_tool_calls(content)
        if text_calls:
            res.tool_calls.extend(text_calls)
            res.tool_syntax = res.tool_syntax or "text"
    res.content = content
    if res.tool_calls and res.finish_reason in ("stop", ""):
        res.finish_reason = "tool_calls"


# --------------------------------------------------------------------------- openai-compatible
class OpenAICompatAdapter(Adapter):
    """llama.cpp server, LM Studio, vLLM, SGLang, KoboldCpp, or any /v1/chat/completions endpoint."""
    name = "openai"

    def _url(self, path: str) -> str:
        return self.config.base_url.rstrip("/") + path

    def _root(self, path: str) -> str:
        base = self.config.base_url.rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        return base + path

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.config.api_key}"} if self.config.api_key else {}

    def probe(self) -> Capabilities:
        c = Capabilities(backend="openai", model=self.config.model)
        try:
            data = _get_json(self._url("/models"), self._headers())
            c.reachable = True
            c.models = [m.get("id", "") for m in data.get("data", [])]
            c.model_present = self.config.model in c.models or len(c.models) == 1
            if len(c.models) == 1 and self.config.model not in c.models:
                c.notes.append(f"server hosts a single model {c.models[0]!r}; requests will be served by it")
        except BackendError as e:
            c.notes.append(f"backend unreachable: {e.message}")
            self.caps = c
            return c
        # llama.cpp extras: exact template application + tokenization.
        try:
            props = _get_json(self._root("/props"), self._headers())
            n_ctx = (props.get("default_generation_settings") or {}).get("n_ctx")
            if isinstance(n_ctx, int):
                c.model_context_length = n_ctx
                if n_ctx < self.config.num_ctx:
                    c.notes.append(f"server n_ctx={n_ctx} is smaller than configured num_ctx={self.config.num_ctx}; "
                                   "effective context is the server's value.")
        except BackendError:
            pass
        c.exact_tokenizer = self.count_tokens([{"role": "user", "content": "ping"}]) is not None
        if not c.exact_tokenizer:
            c.notes.append("no /apply-template + /tokenize endpoints: pre-send counts are estimates")
        c.tools = None
        c.notes.append("tool-calling support is discovered at first use for OpenAI-compatible servers")
        flavor = self._flavor()
        c.version = flavor
        c.features = {"streaming": True, "cancellation": "client-disconnect", "native_tools": "probe-at-use",
                      "structured_output": "response_format json_schema (server-dependent)",
                      "reasoning_channel": "reasoning_content (server-dependent)", "embeddings": "/v1/embeddings (if served)",
                      "exact_tokenizer": c.exact_tokenizer, "flavor": flavor, "vision": self.config.vision}
        self.caps = c
        return c

    def _extend_payload(self, payload: dict, *, think: bool) -> None:
        """Hook for subclasses to add server-specific request fields. Base: nothing."""

    request_id_cb = None            # optional callable(request_id) invoked as soon as response headers arrive

    def _note_response(self, resp) -> str | None:
        """Hook: called with the response object right after headers arrive. Returns a server request id if any."""
        return None

    def _flavor(self) -> str:
        """Identify the server family from vendor endpoints (llama.cpp, vLLM, SGLang, LM Studio, TGI, Tabby/ExLlama)."""
        probes = [("/props", "llama.cpp"), ("/version", "vLLM"), ("/get_model_info", "SGLang"), ("/info", "TGI"),
                  ("/api/v0/models", "LM Studio"), ("/v1/model", "TabbyAPI (ExLlama)")]
        for path, name in probes:
            try:
                _get_json(self._root(path), self._headers(), timeout=3)
                return name
            except Exception:
                continue
        return "generic OpenAI-compatible"

    def count_tokens(self, messages, tools=None) -> int | None:
        if any(m.get("images") or m.get("image_refs") for m in messages):
            return None  # text tokenizer cannot establish visual token count
        try:
            tmpl = _get_json(self._root("/apply-template"), self._headers(), timeout=30,
                             payload={"messages": self._convert(messages, True), "tools": tools or None})
            prompt = tmpl.get("prompt")
            if not isinstance(prompt, str):
                return None
            tok = _get_json(self._root("/tokenize"), self._headers(), timeout=60, payload={"content": prompt})
            tokens = tok.get("tokens")
            return len(tokens) if isinstance(tokens,list) and all(type(t) is int for t in tokens) else None
        except Exception:
            return None

    def _convert(self, messages: list[dict], native: bool) -> list[dict]:
        out = []
        for m in messages:
            role = m["role"]
            if role == "assistant" and m.get("tool_calls"):
                if native:
                    out.append({"role": "assistant", "content": m.get("content") or None,
                                "tool_calls": [{"id": t.id, "type": "function",
                                                "function": {"name": t.name, "arguments": json.dumps(t.arguments or {})}}
                                               for t in m["tool_calls"]]})
                else:
                    blocks = "\n".join(f"<tool_call>\n{json.dumps({'name': t.name, 'arguments': t.arguments or {}})}\n</tool_call>"
                                       for t in m["tool_calls"])
                    out.append({"role": "assistant", "content": (m.get("content", "") + "\n" + blocks).strip()})
            elif role == "tool":
                if native:
                    out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", ""), "content": m["content"]})
                else:
                    out.append({"role": "user", "content": f"<tool_response>\n{m['content']}\n</tool_response>"})
            else:
                if m.get("images"):
                    if role != "user":
                        raise BackendError("malformed", "images must be in user-role messages")
                    if not self.supports_vision():
                        raise BackendError("malformed", "vision not enabled for this backend")
                    content = [{"type": "text", "text": m.get("content", "")}]
                    content += [{"type":"image_url", "image_url":{"url":"data:image/png;base64,"+im}} for im in m["images"]]
                    out.append({"role":role,"content":content})
                else:
                    out.append({"role": role, "content": m.get("content", "")})
        return out

    def chat(self, messages, *, tools=None, sampling=None, think=None, json_schema=None, on_token=None,
             cancel=None, model=None, max_tokens=None) -> GenResult:
        s = sampling or self.config.sampling
        native = bool(tools)
        payload: dict = {"model": model or self.config.model, "messages": self._convert(messages, native),
                         "stream": True, "stream_options": {"include_usage": True},
                         "temperature": s.temperature, "top_p": s.top_p, "top_k": s.top_k, "min_p": s.min_p,
                         "max_tokens": max_tokens or s.max_output_tokens}
        if s.seed is not None:
            payload["seed"] = s.seed
        use_think = self.config.think if think is None else think
        payload["chat_template_kwargs"] = {"enable_thinking": bool(use_think)}
        if native:
            payload["tools"] = tools
        if json_schema is not None:
            payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "out", "schema": json_schema}}
        self._extend_payload(payload, think=use_think)
        res = GenResult(model=payload["model"])
        t0 = time.perf_counter()
        try:
            resp = _request(self._url("/chat/completions"), payload, self._headers(), self.config.request_timeout_s)
        except BackendError as exc:
            # Negotiate only an explicit schema-feature rejection before any bytes
            # have been streamed. Other errors (including invalid schemas, auth,
            # capacity, and interrupted streams) must not be silently retried.
            msg = exc.message.lower()
            unsupported = (exc.kind == "http" and msg.startswith(("http 400:", "http 422:"))
                           and any(k in msg for k in ("response_format", "json_schema"))
                           and any(k in msg for k in ("unsupported", "not supported", "unrecognized", "unknown parameter", "extra inputs are not permitted")))
            if json_schema is None or not unsupported or (cancel is not None and cancel.is_set()):
                raise
            retry = dict(payload)
            retry.pop("response_format", None)
            instruction = "Return only JSON conforming to this schema (prompt guidance, not constrained decoding): " + json.dumps(json_schema, ensure_ascii=False, sort_keys=True)
            ms = [dict(m) for m in payload["messages"]]
            if ms and ms[0]["role"] == "system" and isinstance(ms[0].get("content"), str):
                ms[0]["content"] += "\n\n" + instruction
            else:
                ms.insert(0, {"role": "system", "content": instruction})
            retry["messages"] = ms
            resp = _request(self._url("/chat/completions"), retry, self._headers(), self.config.request_timeout_s)
            res.native_metrics["structured_output"] = {"mode": "prompt_only", "schema_enforced": False, "reason": "native_schema_unsupported"}
        else:
            if json_schema is not None:
                res.native_metrics["structured_output"] = {"mode": "native_schema_requested", "schema_enforced": None}
        res.request_id = self._note_response(resp)
        watcher = _CancelWatcher(resp, cancel)
        content_parts, think_parts = [], []
        intervals = StreamIntervals()
        partial_calls: dict[int, dict] = {}
        try:
            for line in _iter_lines(resp, watcher):
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    raise BackendError("malformed", f"bad SSE payload: {data[:200]}")
                if "error" in obj:
                    raise _classify_http_error(json.dumps(obj["error"]), None)
                if obj.get("usage"):
                    res.prompt_tokens = obj["usage"].get("prompt_tokens")
                    res.completion_tokens = obj["usage"].get("completion_tokens")
                    for key in ("prompt_tokens_details", "completion_tokens_details"):
                        if isinstance(obj["usage"].get(key),dict):
                            res.native_metrics[key] = {k:v for k,v in obj["usage"][key].items() if isinstance(v,(int,float))}
                if obj.get("timings"):
                    t = obj["timings"]
                    res.native_metrics["timings"] = {k:v for k,v in t.items() if isinstance(v,(int,float)) and not isinstance(v,bool)}
                    res.prefill_tps = t.get("prompt_per_second") or res.prefill_tps
                    res.decode_tps = t.get("predicted_per_second") or res.decode_tps
                for ch in obj.get("choices") or []:
                    d = ch.get("delta") or {}
                    pt = d.get("reasoning_content") or d.get("reasoning") or ""
                    pc = d.get("content") or ""
                    if pt or pc:
                        now = time.perf_counter()
                        intervals.observe(now)
                        if res.ttft_s is None:
                            res.ttft_s = now - t0
                    if pt:
                        think_parts.append(pt)
                        if on_token:
                            on_token("thinking", pt)
                    if pc:
                        content_parts.append(pc)
                        if on_token:
                            on_token("content", pc)
                    for tcd in d.get("tool_calls") or []:
                        slot = partial_calls.setdefault(tcd.get("index", 0), {"id": "", "name": "", "args": ""})
                        slot["id"] = tcd.get("id") or slot["id"]
                        fn = tcd.get("function") or {}
                        slot["name"] += fn.get("name") or ""
                        slot["args"] += fn.get("arguments") or ""
                    if ch.get("finish_reason"):
                        res.finish_reason = ch["finish_reason"]
        finally:
            watcher.stop()
            try:
                resp.close()
            except Exception:
                pass
        res.total_s = time.perf_counter() - t0
        for idx in sorted(partial_calls):
            sl = partial_calls[idx]
            tc = ToolCall(id=sl["id"] or f"call_{uuid.uuid4().hex[:10]}", name=sl["name"], arguments=None, raw=sl["args"])
            try:
                a = json.loads(sl["args"] or "{}")
                if not isinstance(a, dict):
                    raise ValueError("arguments must be an object")
                tc.arguments = a
            except Exception as e:
                tc.parse_error = f"arguments not valid JSON: {e}"
            res.tool_calls.append(tc)
        if watcher.fired:
            res.finish_reason = "cancelled"
        elif not res.finish_reason:
            raise BackendError("malformed", "stream ended without finish_reason (incomplete generation)")
        if res.decode_tps is None and res.completion_tokens and res.ttft_s is not None and res.total_s > res.ttft_s:
            res.decode_tps = res.completion_tokens / (res.total_s - res.ttft_s)
        res.native_metrics["stream_chunk_latency"] = intervals.metrics()
        _finish(res, "".join(content_parts), "".join(think_parts), native)
        return res


def make_adapter(config: Config) -> Adapter:
    if config.backend == "basalt":
        from .basalt_backend import BasaltAdapter
        return BasaltAdapter(config)
    return OllamaAdapter(config) if config.backend == "ollama" else OpenAICompatAdapter(config)
