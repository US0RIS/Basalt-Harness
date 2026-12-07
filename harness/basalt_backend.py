"""Dedicated Basalt backend: discovery, validated managed launch, lifecycle, native telemetry.

Generation uses the engine's OpenAI-compatible chat API; everything Basalt-specific is taken
from the installed engine (v0.6.2): `basalt.exe --list-flags`, `basalt.exe serve --help`,
serve/handler.py endpoints and the model header. See reports/v030-completion/basalt-capabilities.md.
"""
from __future__ import annotations
import argparse
import base64
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import warnings
import zlib
from pathlib import Path
from urllib.parse import urlsplit, urlencode
from . import basalt_lifecycle as lc
from .adapters import (OpenAICompatAdapter, Capabilities, BackendError, _get_json, _request,
                       request_session, request_model, request_thinking, request_reasoning)


def parse_prometheus(text: str) -> dict:
    """Prometheus text -> {metric: [(labels_dict, value)]}. Histogram buckets are skipped."""
    out: dict = {}
    for line in text.splitlines():
        if not line or line.startswith('#'):
            continue
        m = re.match(r'([a-zA-Z_:][\w:]*)(?:\{(.*?)\})?\s+(\S+)$', line)
        if not m or m.group(1).endswith('_bucket'):
            continue
        try:
            v = float(m.group(3))
        except ValueError:
            continue
        labels = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(2) or ''))
        out.setdefault(m.group(1), []).append((labels, v))
    return out


def tag(value, kind: str, source: str) -> dict:
    """A telemetry value with provenance. kind: measured | derived | estimated | declared."""
    return {'value': value, 'kind': kind, 'source': source}


def timings_summary(native_metrics: dict, spec_width: int | None = None) -> dict:
    """Per-request telemetry from `usage` and llama.cpp-style `timings`, each labelled measured/derived/estimated."""
    t = (native_metrics or {}).get('timings') or {}
    u = (native_metrics or {}).get('prompt_tokens_details') or {}
    out: dict = {}
    for k in ('cache_n', 'prompt_n', 'prompt_per_second', 'predicted_n', 'predicted_per_second', 'draft_n', 'draft_n_accepted'):
        if isinstance(t.get(k), (int, float)):
            out[k] = tag(t[k], 'measured', 'response.timings.' + k)
    if isinstance(u.get('cached_tokens'), (int, float)):
        out['cached_tokens'] = tag(u['cached_tokens'], 'measured', 'response.usage.prompt_tokens_details.cached_tokens')
    dn, da = t.get('draft_n'), t.get('draft_n_accepted')
    if isinstance(dn, (int, float)) and dn > 0 and isinstance(da, (int, float)):
        out['draft_acceptance_rate'] = tag(da / dn, 'derived', 'draft_n_accepted / draft_n (both measured)')
        pred = t.get('predicted_n')
        if isinstance(pred, (int, float)) and pred > da:
            # every verification round emits (accepted + 1) tokens, so rounds = predicted_n - draft_n_accepted
            out['avg_accepted_length'] = tag(pred / (pred - da), 'estimated',
                                             'tokens per verification round = predicted_n / (predicted_n - draft_n_accepted); assumes one bonus token per round')
    pn, cn = t.get('prompt_n'), t.get('cache_n')
    if isinstance(pn, (int, float)) and isinstance(cn, (int, float)) and pn + cn > 0:
        out['prefix_cache_hit_ratio'] = tag(cn / (pn + cn), 'derived', 'cache_n / (cache_n + prompt_n)')
    return out


def make_test_png(width=224, height=224, left=(220, 30, 30), right=(30, 60, 220)) -> bytes:
    """A small deterministic PNG: left half one colour, right half another (no Pillow needed)."""
    rows = b''.join(b'\x00' + bytes(left) * (width // 2) + bytes(right) * (width - width // 2) for _ in range(height))
    def chunk(typ, data):
        c = struct.pack('>I', len(data)) + typ + data
        return c + struct.pack('>I', zlib.crc32(typ + data) & 0xffffffff)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b'')


class BasaltAdapter(OpenAICompatAdapter):
    name = 'basalt'

    def __init__(self, config):
        super().__init__(config)
        self._managed: lc.ManagedServer | None = None
        self._lock = threading.RLock()
        self._tokenizer_available = None
        self._serve_py = None   # None = not probed yet; '' = probed, none found
        self._install = None
        self._snap = (0.0, None)
        self.last_request_id = None
        self.kv_pool_errors = 0

    # ------------------------------------------------------------------ discovery
    @property
    def _owned(self):
        return self._managed.proc if self._managed else None

    def _serve_python(self):
        """Interpreter able to run the engine's serve/ package (it needs jinja2).

        `basalt serve` defaults to engine/.venv or python3; neither is guaranteed to exist. Discover
        empirically: explicit basalt.python, engine/.venv, a sibling .venv of the engine dir, the harness
        interpreter, then PATH. Verified by actually importing jinja2.
        """
        if self._serve_py is not None:
            return self._serve_py or None
        cfg = self.config.basalt
        engine = Path(cfg.get('engine_dir') or r'C:\Basalt\engine')
        cands = []
        if cfg.get('python'):
            cands.append(Path(cfg['python']).expanduser())
        for base in (engine, engine.parent):
            v = base / '.venv'
            cands += [v / 'Scripts' / 'python.exe', v / 'bin' / 'python', v / 'bin' / 'python3']
        cands.append(Path(sys.executable))
        for name in ('python', 'python3'):
            found = shutil.which(name)
            if found:
                cands.append(Path(found))
        seen = set()
        for c in cands:
            key = str(c).lower()
            if key in seen:
                continue
            seen.add(key)
            if not c.is_file():
                continue
            try:
                r = subprocess.run([str(c), '-c', 'import jinja2'], capture_output=True, timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if r.returncode == 0:
                self._serve_py = str(c)
                return str(c)
        self._serve_py = ''
        return None

    def models(self):
        """Models in models_dir, read from each .basalt header + meta section."""
        return lc.discover_models(Path(self.config.basalt.get('models_dir') or r'C:\Basalt\models'))

    def inventory(self):
        cfg = self.config.basalt
        root = Path(cfg.get('engine_dir') or r'C:\Basalt\engine')
        models = Path(cfg.get('models_dir') or r'C:\Basalt\models')
        bins = root / 'bin'
        return {'engine_dir': str(root), 'engine_present': root.is_dir(),
                'executables': sorted(str(p) for p in bins.iterdir() if p.is_file() and (p.suffix.lower() == '.exe' or os.access(p, os.X_OK))) if bins.is_dir() else [],
                'model_packages': sorted(str(p) for p in models.glob('*.basalt')) if models.is_dir() else [],
                'managed': self._managed is not None and self._managed.alive()}

    def inspect_installation(self, refresh=False):
        """Inventory plus executable version/help and flags from BOTH layers (engine --list-flags, server serve --help)."""
        if self._install is not None and not refresh:
            return self._install
        report = self.inventory()
        root = Path(report['engine_dir']) / 'bin'
        exe = next((p for p in (root / 'basalt.exe', root / 'basalt') if p.is_file()), None)
        if exe:
            report['executable'] = str(exe.resolve())
            py = self._serve_python()
            report['serve_python'] = py or ''
            if not py:
                report['serve_python_note'] = 'no interpreter with jinja2 found; serve --help may fail and managed launch needs explicit launch_argv'
            serve_args = ['serve'] + (['--python', py] if py else []) + ['--help']
            for label, args in (('--version', ['--version']), ('--help', ['--help']), ('--list-flags', ['--list-flags']), ('serve --help', serve_args)):
                try:
                    r = subprocess.run([str(exe.resolve()), *args], capture_output=True, text=True, timeout=60, cwd=str(root.resolve()))
                    report[label] = {'exit_code': r.returncode, 'output': (r.stdout + r.stderr)[:100000]}
                except (OSError, subprocess.TimeoutExpired) as e:
                    report[label] = {'error': str(e)}
            eng = lc.parse_list_flags(report.get('--list-flags', {}).get('output', '')) if report.get('--list-flags', {}).get('exit_code') == 0 else []
            srv = lc.parse_serve_help(report.get('serve --help', {}).get('output', ''))
            report.update(lc.classify_flags(eng, srv))
            if not eng:
                report.setdefault('notes', []).append('`basalt --list-flags` unavailable: engine-layer flags (--spec, --kv, --expert-cache, ...) cannot be validated')
        report['models'] = self.models()
        self._install = report
        return report

    # ------------------------------------------------------------------ launch construction
    def _model_header(self, path):
        try:
            return lc.read_model_header(path)
        except (OSError, ValueError, struct.error):
            return {}

    def native_launch_argv(self, overrides=None, inspection=None):
        """Construct a launch command only from flags the installed engine lists (either layer).
        Unknown flags raise LaunchConfigError (a ValueError) before anything is started."""
        cfg = self.config.basalt
        info = inspection if inspection is not None else self.inspect_installation()
        exe = info.get('executable')
        flags = set(info.get('flags', []))
        if not exe:
            raise ValueError('Basalt executable not found in engine_dir/bin')
        u = urlsplit(self.config.base_url)
        if u.scheme != 'http' or u.hostname not in ('localhost', '127.0.0.1', '::1') or not u.port:
            raise ValueError('managed launch requires loopback URL with explicit port')
        argv = [exe, 'serve']
        # `--python PY` is consumed by basalt.exe itself (top-level usage), not by the server.
        if '--python' in info.get('--help', {}).get('output', ''):
            py = self._serve_python()
            if py:
                argv += ['--python', py]
        model, config = cfg.get('model_path'), cfg.get('config_path')
        if bool(model) == bool(config):
            raise ValueError('set exactly one of basalt.model_path or basalt.config_path')
        if config:
            if '--config' not in flags:
                raise ValueError('installed help does not advertise --config')
            argv += ['--config', str(Path(config).resolve(strict=True))]
            header = {}
        else:
            p = Path(model).resolve(strict=True)
            if p.suffix.lower() != '.basalt' or not p.is_file():
                raise ValueError('model_path must be an existing .basalt package')
            if '--model' not in flags:
                raise ValueError('installed serve help does not advertise --model; use explicit launch_argv')
            argv += ['--model', str(p)]
            header = self._model_header(p)
        opts = {}
        for source in (cfg.get('engine_options', {}), overrides or {}):
            for key, value in source.items():
                k = str(key).removeprefix('--')
                if k in ('host', 'bind', 'address', 'port', 'model', 'config'):
                    raise ValueError('reserved launch option ' + k)
                opts[k] = value
        # Context the harness plans around must be what the engine is started with (engine default is 8192).
        if 'max-context' not in opts and '--max-context' in flags:
            want = int(self.config.num_ctx)
            native = header.get('context_length')
            opts['max-context'] = min(want, native) if isinstance(native, int) and native > 0 else want
        if self.config.vision and 'vision' not in opts and '--vision' in flags:
            opts['vision'] = 'dynamic'
        if '--port' not in flags:
            raise ValueError('installed help does not advertise --port; use explicit launch_argv')
        opts['port'] = u.port
        bind = next((f for f in ('host', 'bind', 'address') if '--' + f in flags), None)
        if bind is None:
            raise ValueError('installed help does not advertise a bind-address flag; use explicit launch_argv')
        opts[bind] = '::1' if u.hostname == '::1' else '127.0.0.1'
        argv += lc.validate_options(opts, flags, reserved=())
        return argv

    def _validate_argv(self, argv, info):
        """Explicit launch_argv gets the same unknown-flag check as generated ones."""
        known = set(info.get('flags', []))
        if '--python' in info.get('--help', {}).get('output', ''):
            known.add('--python')
        if not known:
            return
        given = {a.split('=')[0][2:]: True for a in argv[1:] if isinstance(a, str) and a.startswith('--')}
        lc.validate_options(given, known, reserved=())

    def preflight(self):
        """Validate configuration and environment without starting anything. Returns a report; raises on hard errors."""
        cfg = self.config.basalt
        info = self.inspect_installation()
        argv = cfg.get('launch_argv') or self.native_launch_argv(inspection=info)
        self._validate_argv(argv, info)
        ms = lc.ManagedServer(argv, self.config.base_url, self.config.data_path)
        return {'argv': argv, 'ownership': ms.ownership(), 'models': info.get('models'), 'version': info.get('--version', {}).get('output', '').strip()}

    def tuning_candidates(self):
        """Conservative one-factor screening; the engine's own flag lists are the feature gate."""
        info = self.inspect_installation()
        flags = set(info.get('flags', []))
        base = self.native_launch_argv(inspection=info)
        out = {'baseline': base}
        for k, values in {'spec': [0, 4, 8], 'prompt-cache': [2, 6, 12], 'expert-cache': ['auto'], 'ram-reserve-mib': [2048, 4096]}.items():
            if '--' + k in flags:
                for v in values:
                    out[k + '-' + str(v)] = self.native_launch_argv({k: v}, info)
        return out

    # ------------------------------------------------------------------ lifecycle
    def _bcfg(self, key, default):
        return self.config.basalt.get(key, default)

    def _make_managed(self, argv):
        b = self.config.basalt
        return lc.ManagedServer(argv, self.config.base_url, self.config.data_path,
                                startup_timeout_s=float(b.get('startup_timeout_s', 300)),
                                health_interval_s=float(b.get('health_interval_s', 5)),
                                max_restarts=int(b.get('max_restarts', 3)),
                                backoff_s=tuple(b.get('restart_backoff_s', (2, 5, 15))),
                                api_key=self.config.api_key)

    def _start(self):
        """Managed launch (config basalt.auto_start). Never touches a process that is not harness-owned."""
        cfg = self.config.basalt
        argv = cfg.get('launch_argv') or self.native_launch_argv()
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError('invalid launch_argv')
        if cfg.get('launch_argv'):
            self._validate_argv(argv, self.inspect_installation())
        with self._lock:
            ms = self._make_managed(argv)
            own = ms.ownership()
            if own['owner'] == 'managed' and ms.adopt():
                self._managed = ms
                ms.start_monitor()
                return
            ms.start()          # raises LaunchConfigError if the port is held by an external process
            ms.start_monitor()
            self._managed = ms

    def start(self, authorize=False):
        """Explicit operator start (CLI path). `authorize` stands in for config basalt.auto_start."""
        if not (authorize or self.config.basalt.get('auto_start')):
            raise PermissionError('starting a Basalt server requires basalt.auto_start=true or explicit authorization')
        self._start()
        return self._managed.status()

    def server_status(self):
        ms = self._managed or self._make_managed(['x'])
        own = ms.ownership()
        return {'ownership': own, 'managed_here': self._managed.status() if self._managed else None,
                'health': ms.health()}

    def probe(self):
        with self._lock:
            c = self._connect()
            if not c.reachable and self.config.basalt.get('auto_start', False):
                try:
                    self._start()
                    c = self._connect()
                except (OSError, ValueError, BackendError, TimeoutError, RuntimeError) as e:
                    c.notes.append(f'managed launch failed: {e}')
            self.caps = c
            return c

    def close(self):
        """Stop the server only when this adapter launched it (verified PID + start time). Externals are never touched."""
        with self._lock:
            if self._managed is not None and not self.config.basalt.get('keep_running', False):
                self._managed.stop()
            self._managed = None

    # ------------------------------------------------------------------ connect
    def _connect(self):
        c = Capabilities(backend=self.name, model=self.config.model)
        c.features = {'transport': 'OpenAI-compatible plus documented Basalt diagnostics/session affinity',
                      'vision': self.config.vision, 'streaming': 'probe at use',
                      'prefix_cache': None, 'speculative_decoding': None, 'expert_cache': None,
                      'native_tokenizer': None}
        try:
            d = _get_json(self._url('/models'), self._headers(), timeout=3)
            c.models = [x['id'] for x in d.get('data', []) if isinstance(x, dict) and isinstance(x.get('id'), str)]
            if not c.models:
                c.notes.append('endpoint returned no model IDs')
            c.reachable = True
            c.model_present = self.config.model in c.models
            if not c.model_present:
                c.notes.append('set model to exact advertised ID (%s); not assuming model aliases' % ', '.join(c.models))
        except (BackendError, ValueError, TypeError, AttributeError) as e:
            c.notes.append(f'cannot connect: {e}')
        c.model_info = self.inventory()
        if c.model_present:
            try:
                props = _get_json(self._root('/props?' + urlencode({'model': self.config.model})), self._headers(), timeout=3)
                if isinstance(props, dict):
                    c.model_info['props'] = props
                    native = props.get('basalt') or {}
                    if isinstance(native, dict):
                        c.version = str(native.get('version') or '')
                        c.features['advertised_native_capabilities'] = native.get('capabilities')
                    defaults = props.get('default_generation_settings') or {}
                    n = defaults.get('n_ctx') if isinstance(defaults, dict) else None
                    if type(n) is int and n > 0:
                        c.model_context_length = n
                        self._clamp_num_ctx(c, n)
                    if type(props.get('total_slots')) is int:
                        c.features['total_slots'] = props['total_slots']
                    caps = props.get('chat_template_caps') or {}
                    if isinstance(caps, dict):
                        if isinstance(caps.get('supports_tool_calls'), bool):
                            c.tools = caps['supports_tool_calls']
                        if isinstance(caps.get('supports_reasoning_effort'), bool):
                            c.thinking = c.features['reasoning_effort'] = caps['supports_reasoning_effort']
                    modalities = props.get('modalities') or {}
                    if isinstance(modalities, dict) and isinstance(modalities.get('vision'), bool):
                        c.features['advertised_vision'] = modalities['vision']
                        c.features['vision'] = bool(self.config.vision and modalities['vision'])
                        if self.config.vision and not modalities['vision']:
                            c.notes.append('vision=true in config but the server was started without --vision: image requests will fail')
                    self._tokenizer_available = None
                    c.exact_tokenizer = self.count_tokens([{'role': 'user', 'content': 'ping'}]) is not None
                    c.features['native_tokenizer'] = c.exact_tokenizer
            except (BackendError, ValueError, TypeError):
                pass
        if c.reachable and self.config.basalt.get('native_diagnostics', True):
            native = self.telemetry()
            metrics = native.get('metrics') or {}
            c.features['native_metrics'] = 'metrics' in native
            c.features['session_affinity'] = 'X-Session-Id header; reuse measurable via timings.cache_n / usage.cached_tokens' if 'metrics' in native else None
            c.features['structured_output'] = 'response_format json_schema (grammar-constrained)'
            c.features['cancellation'] = 'client disconnect (no cancel endpoint)'
            if isinstance(metrics, dict) and isinstance(metrics.get('engine'), dict):
                eng = metrics['engine']
                c.features['speculative_decoding'] = {'spec': eng.get('spec'), 'mtp_max': eng.get('mtp_max'), 'lookup': eng.get('lookup')}
                c.features['expert_cache'] = {'slots': eng.get('expert_slots'), 'mib': eng.get('expert_cache_mib'), 'total_experts': eng.get('expert_total')}
                c.features['kv'] = eng.get('kv')
                if not c.version:
                    c.version = str(eng.get('commit', ''))
            c.model_info['native'] = {k: v for k, v in native.items() if k != 'metrics'}
            if isinstance(metrics, dict):
                c.model_info['native']['metrics'] = {k: v for k, v in metrics.items() if k not in ('experts_map',)}
        c.notes.append('Native diagnostics probed; installed build and GPU behavior require operator validation.')
        return c

    def _clamp_num_ctx(self, caps, n_ctx):
        """The harness must never plan past what the engine was started with (/props default_generation_settings.n_ctx)."""
        if self.config.num_ctx > n_ctx:
            msg = f'configured num_ctx={self.config.num_ctx} exceeds the engine --max-context={n_ctx}; clamping num_ctx to {n_ctx}'
            warnings.warn(msg, RuntimeWarning, stacklevel=3)
            caps.notes.append(msg)
            caps.features['num_ctx_clamped_from'] = self.config.num_ctx
            self.config.num_ctx = n_ctx
            if self.config.reserve_output >= n_ctx:
                self.config.reserve_output = max(256, n_ctx // 4)

    # ------------------------------------------------------------------ request shaping
    def _headers(self):
        headers = super()._headers()
        sid = request_session.get()
        if sid and self.config.basalt.get('session_affinity', True):
            headers['X-Session-Id'] = sid
        return headers

    def _extend_payload(self, payload, *, think):
        """Reasoning controls the engine parses (serve/frontend.py, service.py:301): reasoning_effort, reasoning_budget_tokens."""
        r = request_reasoning.get() or {}
        b = self.config.basalt
        effort = r.get('effort') or b.get('reasoning_effort')
        budget = r.get('budget_tokens') if r.get('budget_tokens') is not None else b.get('reasoning_budget_tokens')
        if think:
            if effort:
                if effort not in ('none', 'low', 'medium', 'high', 'xhigh', 'max'):
                    raise ValueError('reasoning effort must be none|low|medium|high|xhigh|max')
                payload['reasoning_effort'] = effort
            if isinstance(budget, int) and not isinstance(budget, bool):
                payload['reasoning_budget_tokens'] = budget

    def _note_response(self, resp):
        rid = None
        try:
            rid = resp.headers.get('X-Request-Id')
        except Exception:
            pass
        self.last_request_id = rid
        cb = self.request_id_cb
        if rid and cb:
            try:
                cb(rid)
            except Exception:
                pass
        return rid

    def chat(self, messages, **kwargs):
        ms = self._managed
        if ms is not None and not ms.alive() and ms.state not in ('restarting', 'starting') and self.config.basalt.get('auto_start'):
            self.probe()
        elif ms is not None and ms.state == 'restarting':
            # monitor is restarting the engine: wait for it rather than failing the request
            end = time.monotonic() + float(self.config.basalt.get('startup_timeout_s', 300))
            while ms.state == 'restarting' and time.monotonic() < end:
                time.sleep(1)
        try:
            return super().chat(messages, **kwargs)
        except BackendError as e:
            if e.kind == 'kv_exhausted' or lc.KV_POOL_MESSAGE in e.message.lower():
                self.kv_pool_errors += 1   # transient capacity condition, not a crash: the conversation is kept
            raise

    # ------------------------------------------------------------------ native tokenizer / templates
    def apply_template(self, messages, tools=None, think=None):
        model = request_model.get() or self.config.model
        think = request_thinking.get() if think is None else think
        payload = {'model': model, 'messages': self._convert(messages, bool(tools)),
                   'chat_template_kwargs': {'enable_thinking': self.config.think if think is None else bool(think)}}
        if tools:
            payload['tools'] = tools
        return _get_json(self._root('/apply-template'), self._headers(), timeout=30, payload=payload).get('prompt')

    def tokenize(self, text, parse_special=True):
        model = request_model.get() or self.config.model
        r = _get_json(self._root('/tokenize'), self._headers(), timeout=60, payload={'model': model, 'content': text, 'parse_special': parse_special})
        return r.get('tokens')

    def detokenize(self, tokens):
        model = request_model.get() or self.config.model
        return _get_json(self._root('/detokenize'), self._headers(), timeout=30, payload={'model': model, 'tokens': tokens}).get('content')

    def count_tokens(self, messages, tools=None):
        if self._tokenizer_available is False or any(m.get('images') or m.get('image_refs') for m in messages):
            return None
        model = request_model.get() or self.config.model
        think = request_thinking.get()
        try:
            payload = {'model': model, 'messages': self._convert(messages, bool(tools)), 'chat_template_kwargs': {'enable_thinking': self.config.think if think is None else bool(think)}}
            if tools:
                payload['tools'] = tools
            rendered = _get_json(self._root('/apply-template'), self._headers(), timeout=10, payload=payload)
            prompt = rendered.get('prompt')
            if not isinstance(prompt, str):
                return None
            result = _get_json(self._root('/tokenize'), self._headers(), timeout=15, payload={'model': model, 'content': prompt, 'parse_special': True})
            tokens = result.get('tokens')
            if not isinstance(tokens, list) or not all(type(t) is int for t in tokens):
                return None
            self._tokenizer_available = True
            return len(tokens)
        except (BackendError, TypeError, ValueError, AttributeError) as e:
            if '404' in str(e) or '405' in str(e):
                self._tokenizer_available = False
            return None

    def count_tokens_messages_api(self, messages):
        """POST /v1/messages/count_tokens (Anthropic dialect, text-only messages): cross-check of count_tokens()."""
        model = request_model.get() or self.config.model
        body = {'model': model, 'messages': [{'role': m['role'], 'content': m.get('content', '')} for m in messages if m['role'] in ('user', 'assistant')]}
        sys_text = '\n'.join(m.get('content', '') for m in messages if m['role'] == 'system')
        if sys_text:
            body['system'] = sys_text
        r = _get_json(self._url('/messages/count_tokens'), self._headers(), timeout=15, payload=body)
        return r.get('input_tokens')

    # ------------------------------------------------------------------ multimodal helper
    def describe_image(self, png_bytes: bytes, question='What colours do you see in this image? Answer briefly.', max_tokens=200):
        """Send one image through the normal chat path (needs the server started with --vision)."""
        res = self.chat([{'role': 'user', 'content': question, 'images': [base64.b64encode(png_bytes).decode()]}],
                        think=False, max_tokens=max_tokens)
        return res

    # ------------------------------------------------------------------ native control
    def control(self, operation, *, authorize=False, model=None, reserve_mib=None, request_id=None):
        """Operator-only native controls, never callable by model tools. No retry on mutation.
        Answer-now shortens reasoning; it is not cancellation. The engine owns VRAM allocation.
        """
        if not authorize:
            raise PermissionError('explicit operator authorization required for native state changes')
        u = urlsplit(self.config.base_url)
        if u.scheme not in ('http', 'https') or u.hostname not in ('localhost', '127.0.0.1', '::1'):
            raise ValueError('native control is restricted to configured loopback servers')
        if operation in ('load', 'unload'):
            model = model or self.config.model
            caps = self._connect()
            if not caps.reachable or model not in caps.models:
                raise ValueError('model is not advertised by configured server')
            path = '/v1/' + operation
            body = {'model': model}
        elif operation in ('sleep', 'wake'):
            path = '/' + operation
            body = {}
        elif operation == 'vram':
            if reserve_mib is not None and (type(reserve_mib) is not int or not 0 <= reserve_mib <= 2**31 - 1):
                raise ValueError('reserve_mib must be nonnegative integer or null')
            path = '/v1/vram'
            body = {'reserve_mib': reserve_mib}
        elif operation == 'answer-now':
            request_id = request_id or self.last_request_id
            if not isinstance(request_id, str) or not request_id or len(request_id) > 256:
                raise ValueError('explicit native request ID required')
            path = '/v1/answer_now'
            body = {'request_id': request_id}
        else:
            raise ValueError('unknown native control')
        result = _get_json(self._root(path), self._headers(), timeout=float(self.config.basalt.get('control_timeout_s', 120)), payload=body)
        if not isinstance(result, dict):
            raise BackendError('malformed', 'unexpected native control response')
        return result

    def answer_now(self, request_id=None):
        return self.control('answer-now', authorize=True, request_id=request_id)

    def supports_vision(self):
        return bool(self.config.vision and not (self.caps and self.caps.features.get('advertised_vision') is False))

    # ------------------------------------------------------------------ telemetry
    def _get_text(self, path, timeout=3):
        with _request(self._root(path), None, {**super()._headers(), 'Accept': 'text/plain'}, timeout) as r:
            return r.read(8_000_000).decode('utf-8', 'replace')

    def telemetry(self):
        result = {}
        for path in ('health', 'metrics', 'slots', 'v1/status'):
            try:
                value = _get_json(self._root('/' + path), super()._headers(), timeout=2)
                if isinstance(value, (dict, list)):
                    result[path] = value
            except (BackendError, ValueError, TypeError):
                pass
        return result

    def prometheus(self):
        """Prometheus /metrics parsed to {metric: [(labels, value)]}."""
        return parse_prometheus(self._get_text('/metrics?format=prometheus'))

    def process_stats(self):
        """RSS/CPU of the managed server's process tree (psutil, measured). None when the server is not ours."""
        ms = self._managed
        if ms is None or not ms.pid:
            return None
        try:
            ps = lc._psutil()
            root = ps.Process(ms.pid)
            procs = [root] + root.children(recursive=True)
            rss = sum(p.memory_info().rss for p in procs)
            for p in procs:
                p.cpu_percent(None)
            time.sleep(0.3)
            cpu = sum(p.cpu_percent(None) for p in procs)
            return {'pids': [p.pid for p in procs], 'rss_mb': round(rss / 2**20, 1), 'cpu_pct': round(cpu, 1),
                    'source': {'rss_mb': 'measured:psutil', 'cpu_pct': 'measured:psutil'}}
        except Exception:
            return None

    def gpu_stats(self):
        from .hardware import gpus
        g = [x for x in gpus() if x.get('vendor') == 'nvidia']
        return {'gpus': g, 'source': 'measured:nvidia-smi'} if g else None

    def metrics_report(self):
        """Native engine metrics, each labelled measured / derived / estimated."""
        out = {}
        try:
            p = self.prometheus()
        except BackendError as e:
            return {'error': str(e)}
        def one(name):
            v = p.get(name)
            return v[0][1] if v else None
        for n in ('basalt_requests_running', 'basalt_requests_waiting', 'basalt_prompt_tokens_total', 'basalt_generation_tokens_total',
                  'basalt_prefix_cache_hit_tokens_total', 'basalt_prefix_cache_query_tokens_total', 'basalt_draft_tokens_total',
                  'basalt_draft_tokens_accepted_total', 'basalt_decode_tokens_per_second', 'basalt_prefill_tokens_per_second',
                  'basalt_max_context_tokens', 'basalt_experts', 'basalt_experts_spilled', 'basalt_ram_used_bytes', 'basalt_ram_total_bytes'):
            if one(n) is not None:
                out[n] = tag(one(n), 'measured', '/metrics (prometheus)')
        for n in ('basalt_gpu_memory_used_bytes', 'basalt_gpu_memory_total_bytes', 'basalt_gpu_utilization_ratio'):
            if p.get(n):
                out[n] = tag(p[n][0][1], 'measured', '/metrics (prometheus)')
        dq, dh = one('basalt_prefix_cache_query_tokens_total'), one('basalt_prefix_cache_hit_tokens_total')
        if dq:
            out['prefix_cache_hit_ratio'] = tag(dh / dq, 'derived', 'prefix_cache_hit_tokens / prefix_cache_query_tokens')
        dt, da = one('basalt_draft_tokens_total'), one('basalt_draft_tokens_accepted_total')
        if dt:
            out['draft_acceptance_rate'] = tag(da / dt, 'derived', 'draft_tokens_accepted / draft_tokens')
        try:
            js = _get_json(self._root('/metrics'), super()._headers(), timeout=5)
            eng = js.get('engine') or {}
            for k in ('expert_slots', 'expert_cache_mib', 'expert_total', 'ram_experts_mib', 'vram_free_mib', 'kv', 'spec'):
                if k in eng:
                    out['engine.' + k] = tag(eng[k], 'measured', '/metrics (json) engine.' + k)
            em = js.get('experts_map') or {}
            tiers = em.get('tier')
            if isinstance(tiers, list) and tiers:
                names = {0: 'vram', 1: 'peer_card', 2: 'ram', 3: 'file'}   # docs/running.md: experts_map tier codes
                out['experts_sampled_by_tier'] = tag({names.get(t, str(t)): tiers.count(t) for t in sorted(set(tiers))}, 'measured',
                                                     f'/metrics experts_map.tier over {len(tiers)} sampled of {em.get("total")} experts')
            gp = ((js.get('hardware') or {}).get('gpus') or [{}])[0]
            if isinstance(gp.get('vram_parts'), dict):
                out['vram_parts_bytes'] = tag(gp['vram_parts'], 'measured', '/metrics hardware.gpus[0].vram_parts (engine accounting: experts/kv/other)')
            if gp.get('expert_slots') is not None:
                out['expert_slots_now'] = tag(gp['expert_slots'], 'measured', '/metrics hardware.gpus[0].expert_slots')
            hits = [r.get('hit') for r in (_get_json(self._root('/slots'), super()._headers(), timeout=3) or []) if isinstance(r, dict) and isinstance(r.get('hit'), dict)]
            if hits:
                out['expert_lookup_hit_split'] = tag(hits, 'measured', '/slots[].hit (vram/peer/cpu lookups of last window; per slot)')
        except (BackendError, ValueError):
            pass
        return out

    def resource_snapshot(self, max_age_s=0.5):
        """Capacity/usage snapshot from real endpoints. Keys are a stable contract for the KV-aware scheduler."""
        ts0, cached = self._snap
        if cached is not None and time.time() - ts0 < max_age_s:
            return cached
        src, snap = {}, {'kv_total_tokens': None, 'kv_free_tokens': None, 'slots_total': None, 'slots_busy': None, 'max_context': None,
                         'vram_used_mb': None, 'vram_total_mb': None}
        try:
            st = _get_json(self._root('/v1/status'), super()._headers(), timeout=2)
            slots = _get_json(self._root('/slots'), super()._headers(), timeout=2)
        except (BackendError, ValueError, TypeError):
            return None
        if not isinstance(st, dict):
            return None
        ctx = st.get('context') or {}
        snap['max_context'] = ctx.get('native')
        src['max_context'] = 'measured:/v1/status.context.native'
        conc = st.get('concurrency') or {}
        snap['slots_total'] = conc.get('serving')
        src['slots_total'] = 'measured:/v1/status.concurrency.serving'
        ceiling = ctx.get('elastic_kv_ceiling')
        rows = slots if isinstance(slots, list) else []
        held = sum(int(r.get('ctx_used') or 0) for r in rows if isinstance(r, dict))
        idle_held = sum(int(r.get('ctx_used') or 0) for r in rows if isinstance(r, dict) and not r.get('is_processing'))
        if isinstance(ceiling, int) and ceiling > 0:
            snap['kv_total_tokens'] = ceiling
            src['kv_total_tokens'] = 'measured:/v1/status.context.elastic_kv_ceiling'
            snap['kv_free_tokens'] = max(0, ceiling - held)
            src['kv_free_tokens'] = 'derived:elastic_kv_ceiling minus sum(/slots[].ctx_used); parked/idle conversations count as used (see kv_idle_held_tokens, reclaimable)'
        elif isinstance(snap['slots_total'], int) and isinstance(snap['max_context'], int) and not (st.get('context') or {}).get('elastic_kv_ceiling'):
            snap['kv_total_tokens'] = snap['slots_total'] * snap['max_context']
            src['kv_total_tokens'] = 'estimated:slots_total*max_context (no elastic KV pool reported: --no-kv-pool layout)'
            snap['kv_free_tokens'] = max(0, snap['kv_total_tokens'] - held)
            src['kv_free_tokens'] = 'derived:kv_total minus sum(/slots[].ctx_used)'
        busy = sum(1 for r in rows if isinstance(r, dict) and r.get('is_processing'))
        snap['slots_busy'] = busy
        src['slots_busy'] = 'measured:/slots[].is_processing'
        gpu = (st.get('machine') or {}).get('gpu') or {}
        if gpu.get('used_mib') is not None:
            snap['vram_used_mb'], snap['vram_total_mb'] = gpu.get('used_mib'), gpu.get('total_mib')
            src['vram_used_mb'] = src['vram_total_mb'] = 'measured:/v1/status.machine.gpu (whole GPU, all processes)'
        snap.update(kv_idle_held_tokens=idle_held, kv_held_tokens=held, queued=conc.get('queued'), preempted=conc.get('preempted'),
                    running=conc.get('running'), loaded=st.get('loaded'), engine=st.get('engine'),
                    ram_used_gb=((st.get('machine') or {}).get('ram') or {}).get('used_gib'))
        src['kv_idle_held_tokens'] = src['kv_held_tokens'] = 'measured:/slots[].ctx_used'
        src['queued'] = src['preempted'] = src['running'] = 'measured:/v1/status.concurrency'
        snap['source'] = src
        snap['ts'] = time.time()
        self._snap = (snap['ts'], snap)
        return snap

    def wait_slots_idle(self, timeout=15.0):
        """Poll /slots until no slot is processing. Returns seconds waited or None on timeout (proves a cancel freed the slot)."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            try:
                rows = _get_json(self._root('/slots'), super()._headers(), timeout=2)
            except (BackendError, ValueError):
                rows = None
            if isinstance(rows, list) and not any(r.get('is_processing') for r in rows):
                return time.monotonic() - t0
            time.sleep(0.1)
        return None


# --------------------------------------------------------------------------- CLI: python -m harness.basalt_backend
def _load(args):
    from .config import Config
    return Config.load(args.config)


def _main(argv=None):
    ap = argparse.ArgumentParser(prog='python -m harness.basalt_backend', description='Managed Basalt server lifecycle')
    ap.add_argument('cmd', choices=['flags', 'models', 'preflight', 'up', 'supervise', 'down', 'status'])
    ap.add_argument('--config', default=None)
    ap.add_argument('--authorize', action='store_true', help='authorize launching (alternative to basalt.auto_start=true)')
    a = ap.parse_args(argv)
    cfg = _load(a)
    if cfg.backend != 'basalt':
        raise SystemExit('config backend must be basalt')
    ad = BasaltAdapter(cfg)
    if a.cmd == 'flags':
        i = ad.inspect_installation()
        print(json.dumps({k: i.get(k) for k in ('executable', 'engine_flags', 'server_flags')}, indent=1))
    elif a.cmd == 'models':
        print(json.dumps(ad.models(), indent=1))
    elif a.cmd == 'preflight':
        print(json.dumps(ad.preflight(), indent=1, default=str))
    elif a.cmd == 'status':
        print(json.dumps(ad.server_status(), indent=1, default=str))
    elif a.cmd == 'down':
        print(json.dumps(lc.stop_recorded(cfg.data_path), indent=1))
    elif a.cmd == 'supervise':
        # Detached supervisor: owns the process tree, monitors health and restarts it within budget.
        argv_l = cfg.basalt.get('launch_argv') or ad.native_launch_argv()
        ms = ad._make_managed(argv_l)
        ms.supervisor = True
        ms.start()
        ms.start_monitor()
        while ms.state != 'failed' and ms.read_record() is not None:
            time.sleep(2)
        ms.stop(graceful=False)
    elif a.cmd == 'up':
        if not (a.authorize or cfg.basalt.get('auto_start')):
            raise SystemExit('refusing: pass --authorize or set basalt.auto_start=true to authorize launching')
        info = ad.preflight()
        own = info['ownership']
        if own['owner'] != 'free':
            print(json.dumps({'started': False, 'ownership': own}, indent=1, default=str))
            return 0 if own['owner'] == 'managed' else 2
        cfg_arg = (['--config', str(Path(a.config).resolve())] if a.config else []) + ['--authorize']
        flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS | getattr(subprocess, 'CREATE_NO_WINDOW', 0)) if os.name == 'nt' else 0
        sup_log = open(cfg.data_path / 'basalt-supervisor.log', 'ab')
        p = subprocess.Popen([sys.executable, '-m', 'harness.basalt_backend', 'supervise', *cfg_arg], stdin=subprocess.DEVNULL,
                             stdout=sup_log, stderr=subprocess.STDOUT, creationflags=flags, cwd=str(Path(__file__).resolve().parent.parent),
                             env={**os.environ, 'HARNESS_DATA_DIR': str(cfg.data_path)})
        end = time.monotonic() + float(cfg.basalt.get('startup_timeout_s', 300)) + 30
        ms = ad._make_managed(info['argv'])
        while time.monotonic() < end:
            if p.poll() is not None:
                raise SystemExit(f'supervisor exited ({p.returncode}); see basalt-supervisor.log / basalt-server.log')
            rec = ms.read_record()
            if rec and ms.ready():
                print(json.dumps({'started': True, 'supervisor_pid': rec.get('supervisor_pid'), 'server_pid': rec['server_pid'], 'argv': rec['argv']}, indent=1))
                return 0
            time.sleep(1)
        raise SystemExit('timed out waiting for the supervised server')
    return 0


if __name__ == '__main__':
    sys.exit(_main())
