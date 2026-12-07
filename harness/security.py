"""API authentication/authorization, rate limiting, and secret redaction.

Scopes:
  inference  chat endpoints (OpenAI- and Ollama-style)
  read       status, tasks, timelines, event stream, hardware
  approve    approve/deny pending actions
  admin      jobs, memory, keys, sessions, config-affecting operations

Auth modes:
  required       every endpoint except /health needs a key with the right scope (default)
  local-trusted  loopback clients may use `inference` and `read` without a key (for clients that cannot
                 send keys, e.g. Ollama-protocol apps). approve/admin ALWAYS need a key. Requests carrying
                 a browser Origin, a non-loopback Host header (DNS rebinding), or a non-JSON POST body are
                 refused in this mode.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SCOPES = ("inference", "read", "approve", "admin")


# ------------------------------------------------------------------------------ keys
class KeyStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.keys: list[dict] = []
        if self.path.exists():
            try:
                self.keys = json.loads(self.path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.keys = []

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.keys, indent=1), encoding="utf-8")
        tmp.replace(self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def create(self, label: str, scopes: list[str]) -> str:
        bad = [s for s in scopes if s not in SCOPES]
        if bad:
            raise ValueError(f"unknown scopes {bad}; valid: {SCOPES}")
        token = "bh_" + secrets.token_urlsafe(32)
        with self.lock:
            self.keys.append({"id": secrets.token_hex(4), "label": label, "scopes": scopes, "created": time.time(),
                              "sha256": hashlib.sha256(token.encode()).hexdigest(), "revoked": False})
            self._save()
        return token

    def revoke(self, key_id: str) -> bool:
        with self.lock:
            for k in self.keys:
                if k["id"] == key_id:
                    k["revoked"] = True
                    self._save()
                    return True
        return False

    def lookup(self, token: str) -> dict | None:
        if not token:
            return None
        h = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            for k in self.keys:
                if not k["revoked"] and hmac.compare_digest(k["sha256"], h):
                    return k
        return None

    def list(self) -> list[dict]:
        return [{k: v for k, v in key.items() if k != "sha256"} for key in self.keys]

    def empty(self) -> bool:
        return not any(not k["revoked"] for k in self.keys)


# ------------------------------------------------------------------------------ rate limiting
class TokenBucket:
    def __init__(self, rate_per_min: float, burst: int):
        self.rate = rate_per_min / 60.0
        self.burst = burst
        self.state: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            tokens, last = self.state.get(key, (float(self.burst), now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens < 1:
                self.state[key] = (tokens, now)
                return False
            self.state[key] = (tokens - 1, now)
            return True


@dataclass
class AuthDecision:
    ok: bool
    status: int = 200
    reason: str = ""
    principal: str = "anonymous"
    scopes: tuple = ()


def is_loopback(addr: str) -> bool:
    try:
        return ipaddress.ip_address(addr.split("%")[0]).is_loopback
    except ValueError:
        return False


LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


class Authenticator:
    def __init__(self, keys: KeyStore, mode: str, rate_per_min: float = 120, burst: int = 30):
        if mode not in ("required", "local-trusted"):
            raise ValueError("auth.mode must be 'required' or 'local-trusted'")
        self.keys, self.mode = keys, mode
        self.bucket = TokenBucket(rate_per_min, burst)

    def check(self, scope: str, headers, client_ip: str, method: str) -> AuthDecision:
        token = ""
        auth = headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        token = token or headers.get("X-API-Key", "").strip()
        key = self.keys.lookup(token)
        principal = f"key:{key['id']}" if key else f"ip:{client_ip}"
        if not self.bucket.allow(principal):
            return AuthDecision(False, 429, "rate limit exceeded", principal)
        if key:
            if scope in key["scopes"]:
                return AuthDecision(True, principal=principal, scopes=tuple(key["scopes"]))
            return AuthDecision(False, 403, f"key lacks scope '{scope}'", principal)
        if token:
            return AuthDecision(False, 401, "invalid or revoked API key", principal)
        if self.mode == "local-trusted" and scope in ("inference", "read") and is_loopback(client_ip):
            host = headers.get("Host", "").rsplit(":", 1)[0].lower() if headers.get("Host") else ""
            if host and host not in LOOPBACK_HOSTS:
                return AuthDecision(False, 403, "Host header is not loopback (DNS-rebinding protection)", principal)
            if headers.get("Origin"):
                return AuthDecision(False, 403, "browser-originated requests need an API key", principal)
            if method == "POST" and "application/json" not in headers.get("Content-Type", "") and \
                    "application/x-ndjson" not in headers.get("Content-Type", ""):
                # Ollama clients send JSON bodies; html forms/simple CORS requests cannot set this header.
                if headers.get("Content-Type"):
                    return AuthDecision(False, 415, "POST bodies must be application/json", principal)
            return AuthDecision(True, principal="local-trusted", scopes=("inference", "read"))
        return AuthDecision(False, 401, f"authentication required (scope '{scope}')", principal)


# ------------------------------------------------------------------------------ redaction
class Redactor:
    PATTERNS = [
        re.compile(r"\bbh_[A-Za-z0-9_\-]{20,}"),                        # harness keys
        re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{16,}"),           # OpenAI / Anthropic style
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),                      # GitHub tokens
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                               # AWS access key id
        re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),                    # Slack
        re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),                         # Google API key
        re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{16,}"),
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
        re.compile(r"(?i)\b(api[_-]?key|secret|password|passwd|token)\b(\s*[:=]\s*)(['\"]?)[^\s'\"]{8,}\3"),
    ]

    def __init__(self, extra_secrets: list[str] | None = None):
        self.literals = [s for s in (extra_secrets or []) if s and len(s) >= 6]

    def add(self, secret: str):
        if secret and len(secret) >= 6 and secret not in self.literals:
            self.literals.append(secret)

    def __call__(self, text):
        if not isinstance(text, str) or not text:
            return text
        for lit in self.literals:
            text = text.replace(lit, "[REDACTED]")
        for p in self.PATTERNS:
            if p.groups >= 3:
                text = p.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
            elif p.groups == 1:
                text = p.sub(lambda m: f"{m.group(1)} [REDACTED]", text)
            else:
                text = p.sub("[REDACTED]", text)
        return text

    def deep(self, obj):
        if isinstance(obj, str):
            return self(obj)
        if isinstance(obj, dict):
            return {k: self.deep(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.deep(v) for v in obj]
        return obj
