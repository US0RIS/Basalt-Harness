"""Unit tests for the Basalt backend using fixtures captured from engine v0.6.2 (no GPU needed)."""
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness import basalt_lifecycle as lc
from harness import autotune, bench
from harness.adapters import BackendError, _classify_http_error
from harness.basalt_backend import BasaltAdapter, make_test_png, parse_prometheus, timings_summary
from harness.config import Config

FX = Path(__file__).parent / 'fixtures'


def fixture_info():
    eng = lc.parse_list_flags((FX / 'basalt_list_flags.txt').read_text(encoding='utf-8'))
    srv = lc.parse_serve_help((FX / 'basalt_serve_help.txt').read_text(encoding='utf-8'))
    return {'executable': sys.executable, **lc.classify_flags(eng, srv)}


def fake_basalt(path, meta=None):
    meta = json.dumps(meta or {'name': 'Fake-1B', 'gguf_kv': {'general.architecture': 'x', 'x.context_length': 4096}}).encode()
    head = bytearray(lc.HEADER_BYTES)
    n, off = 2, lc.HEADER_BYTES
    struct.pack_into('<8sIIQ40s', head, 0, b'BASALTMF', 2, n, off + len(meta) + 8, b'')
    struct.pack_into('<64sQQ32s16s', head, 64, b'vision/mmproj', off, 8, b'', b'')
    struct.pack_into('<64sQQ32s16s', head, 64 + 128, b'meta', off + 8, len(meta), b'', b'')
    Path(path).write_bytes(bytes(head) + b'\0' * 8 + meta)


class Flags(unittest.TestCase):
    def test_both_layers_parsed(self):
        i = fixture_info()
        self.assertIn('--max-context', i['engine_flags'])
        for f in ('--spec', '--kv', '--expert-cache', '--prompt-cache', '--drafter'):
            self.assertIn(f, i['engine_flags'])
            self.assertNotIn(f, i['server_flags'])      # serve --help alone misses them (the old bug)
        for f in ('--vision', '--max-running', '--port', '--host', '--model', '--no-kv-pool'):
            self.assertIn(f, i['server_flags'])
        for bad in ('--threads', '--parallel', '--slots', '--ctx-size', '--flash-attn'):
            self.assertNotIn(bad, i['flags'])

    def test_unknown_flag_fails_with_suggestion(self):
        with self.assertRaises(lc.LaunchConfigError) as cm:
            lc.validate_options({'max-contxt': 1, 'spec': 4}, fixture_info()['flags'])
        self.assertIn('--max-context', str(cm.exception))
        with self.assertRaises(lc.LaunchConfigError):
            lc.validate_options({'port': 1}, fixture_info()['flags'])

    def test_resource_options_are_real_flags(self):
        flags = set(fixture_info()['flags'])
        for k in autotune.RESOURCE_OPTIONS | set(autotune.BEHAVIOR_CHANGING_OPTIONS):
            self.assertIn('--' + k, flags, k)
        for prof, spec in autotune.PROFILE_OPTIONS.items():
            for k in {**spec['safe'], **spec['opt_in']}:
                self.assertIn('--' + k, flags, (prof, k))

    def test_launch_argv_defaults_and_vision(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'm.basalt'
            fake_basalt(p)
            cfg = Config(backend='basalt', base_url='http://127.0.0.1:8080/v1', model='Fake-1B', vision=True, num_ctx=100000,
                         basalt={'model_path': str(p), 'engine_options': {'max-running': 4}})
            argv = BasaltAdapter(cfg).native_launch_argv(inspection=fixture_info())
            self.assertEqual(argv[argv.index('--max-context') + 1], '4096')      # clamped to model header context_length
            self.assertEqual(argv[argv.index('--vision') + 1], 'dynamic')
            self.assertEqual(argv[argv.index('--max-running') + 1], '4')
            with self.assertRaises(ValueError):
                BasaltAdapter(cfg).native_launch_argv({'bogus-flag': 1}, fixture_info())


class ModelsAndOwnership(unittest.TestCase):
    def test_model_discovery_reads_header(self):
        with tempfile.TemporaryDirectory() as d:
            fake_basalt(Path(d) / 'a.basalt')
            (Path(d) / 'bad.basalt').write_bytes(b'nope' * 100)
            ms = {Path(m['path']).name: m for m in lc.discover_models(d)}
            self.assertEqual(ms['a.basalt']['name'], 'Fake-1B')
            self.assertEqual(ms['a.basalt']['context_length'], 4096)
            self.assertTrue(ms['a.basalt']['has_vision'])
            self.assertIn('error', ms['bad.basalt'])

    def test_external_port_holder_detected_and_not_killed(self):
        s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(1)
        port = s.getsockname()[1]
        victim = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])
        try:
            with tempfile.TemporaryDirectory() as d:
                ms = lc.ManagedServer([sys.executable], f'http://127.0.0.1:{port}/v1', d)
                self.assertEqual(ms.ownership()['owner'], 'external')
                with self.assertRaises(lc.LaunchConfigError):
                    ms.start()
                # stale/forged record: right PID, wrong start time -> must not be signalled
                Path(d, 'basalt-managed.json').write_text(json.dumps({'server_pid': victim.pid, 'server_create_time': 1.0, 'port': port}))
                out = lc.stop_recorded(d)
                self.assertFalse(out['stopped'])
                self.assertIsNone(victim.poll())
        finally:
            victim.kill(); s.close()

    def test_failure_classification(self):
        self.assertEqual(lc.classify_failure_text('the KV pool had no room for this conversation'), 'kv_pool_exhausted')
        self.assertEqual(lc.classify_failure_text('CUDA error: out of memory'), 'cuda_oom')
        self.assertIsNone(lc.classify_failure_text('all fine'))
        self.assertEqual(_classify_http_error('prompt leaves no room to answer in the context (C)', 400).kind, 'context_overflow')


FAKE_SERVER = r'''
import sys, json
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer
class LoopbackServer(HTTPServer):
    def server_bind(self):
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        b=json.dumps({"status":"ok","loaded":True,"loading":False}).encode()
        self.send_response(200);self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b)
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length",0)));self.send_response(200);self.send_header("Content-Length","2");self.end_headers();self.wfile.write(b"{}")
print("binding loopback", flush=True)
server=LoopbackServer(("127.0.0.1",int(sys.argv[1])),H)
print("listening", server.server_address, flush=True)
server.serve_forever()
'''


class ManagedLifecycle(unittest.TestCase):
    def _server(self, d, port, **kw):
        script = Path(d) / 'fake.py'
        script.write_text(FAKE_SERVER)
        return lc.ManagedServer([sys.executable, str(script), str(port)], f'http://127.0.0.1:{port}/v1', d, startup_timeout_s=20,
                                health_interval_s=0.3, backoff_s=(0.1,), **kw)

    def _free_port(self):
        s = socket.socket(); s.bind(('127.0.0.1', 0)); p = s.getsockname()[1]; s.close(); return p

    def test_start_crash_restart_budget_stop(self):
        with tempfile.TemporaryDirectory() as d:
            ms = self._server(d, self._free_port(), max_restarts=1)
            try:
                ms.start(); ms.start_monitor()
                self.assertEqual(ms.ownership()['owner'], 'managed')
                first = ms.pid
                lc.kill_tree(first)
                t = time.time() + 20
                while time.time() < t and ms.restarts < 1:
                    time.sleep(.2)
                while time.time() < t and not (ms.state == 'running' and ms.ready()):
                    time.sleep(.2)
                self.assertEqual(ms.restarts, 1)
                self.assertNotEqual(ms.pid, first)
                lc.kill_tree(ms.pid)                      # second crash exceeds the budget of 1
                t = time.time() + 20
                while time.time() < t and ms.state != 'failed':
                    time.sleep(.2)
                self.assertEqual(ms.state, 'failed')
                kinds = [e['kind'] for e in ms.events]
                self.assertIn('restart_budget_exhausted', kinds)
                self.assertTrue((Path(d) / 'basalt-events.jsonl').exists())
            finally:
                ms.stop(graceful=False)
            self.assertFalse(ms.alive())

    def test_graceful_stop_removes_record(self):
        with tempfile.TemporaryDirectory() as d:
            ms = self._server(d, self._free_port())
            ms.start()
            pid = ms.pid
            res = ms.stop()
            self.assertTrue(res['stopped'])
            self.assertFalse(lc.process_matches(pid, ms.create_time))
            self.assertFalse(Path(d, 'basalt-managed.json').exists())


def serve(handler):
    srv = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class AdapterFeatures(unittest.TestCase):
    def test_resource_snapshot_from_fixtures_and_contract_keys(self):
        status = (FX / 'basalt_v1_status.json').read_text(encoding='utf-8')
        slots = (FX / 'basalt_slots.json').read_text(encoding='utf-8')
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                b = (status if self.path == '/v1/status' else slots).encode()
                self.send_response(200); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)
        srv = serve(H)
        try:
            a = BasaltAdapter(Config(backend='basalt', model='m', base_url=f'http://127.0.0.1:{srv.server_port}/v1'))
            s = a.resource_snapshot(0)
            for k in ('kv_total_tokens', 'kv_free_tokens', 'slots_total', 'slots_busy', 'max_context', 'vram_used_mb', 'vram_total_mb', 'source', 'ts'):
                self.assertIn(k, s)
            self.assertEqual(s['slots_busy'], 0)
            self.assertEqual(s['kv_free_tokens'], s['kv_total_tokens'])
            self.assertTrue(s['source']['kv_total_tokens'].startswith('measured:'))
            self.assertTrue(s['source']['kv_free_tokens'].startswith('derived:'))
        finally:
            srv.shutdown()

    def test_resource_snapshot_none_when_unreachable(self):
        a = BasaltAdapter(Config(backend='basalt', model='m', base_url='http://127.0.0.1:9/v1'))
        self.assertIsNone(a.resource_snapshot(0))

    def test_payload_has_reasoning_controls_and_clamp(self):
        seen = {}
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                b = json.dumps({'data': [{'id': 'm'}]} if 'models' in self.path else {'default_generation_settings': {'n_ctx': 8192}}).encode()
                self.send_response(200); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)
            def do_POST(self):
                seen.update(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                chunk = 'data: ' + json.dumps({'choices': [{'delta': {'content': 'ok'}, 'finish_reason': 'stop'}]}) + '\n\ndata: [DONE]\n\n'
                self.send_response(200); self.send_header('X-Request-Id', 'rid-1'); self.send_header('Content-Type', 'text/event-stream'); self.end_headers(); self.wfile.write(chunk.encode())
        srv = serve(H)
        try:
            cfg = Config(backend='basalt', model='m', base_url=f'http://127.0.0.1:{srv.server_port}/v1', num_ctx=100000, reserve_output=1000)
            cfg.basalt.update(reasoning_effort='low', reasoning_budget_tokens=512)
            a = BasaltAdapter(cfg)
            with self.assertWarns(RuntimeWarning):
                a.probe()
            self.assertEqual(cfg.num_ctx, 8192)
            r = a.chat([{'role': 'user', 'content': 'x'}], think=True)
            self.assertEqual((seen['reasoning_effort'], seen['reasoning_budget_tokens']), ('low', 512))
            self.assertEqual(r.request_id, 'rid-1')
            seen.clear(); a.chat([{'role': 'user', 'content': 'x'}], think=False)
            self.assertNotIn('reasoning_effort', seen)
        finally:
            srv.shutdown()

    def test_telemetry_labels_and_prometheus(self):
        nm = {'timings': {'cache_n': 90, 'prompt_n': 10, 'predicted_n': 100, 'draft_n': 80, 'draft_n_accepted': 60, 'predicted_per_second': 200.0},
              'prompt_tokens_details': {'cached_tokens': 90}}
        t = timings_summary(nm)
        self.assertEqual(t['draft_acceptance_rate']['value'], .75)
        self.assertEqual(t['draft_acceptance_rate']['kind'], 'derived')
        self.assertEqual(t['avg_accepted_length']['kind'], 'estimated')
        self.assertAlmostEqual(t['avg_accepted_length']['value'], 2.5)
        self.assertEqual(t['cache_n']['kind'], 'measured')
        self.assertAlmostEqual(t['prefix_cache_hit_ratio']['value'], .9)
        p = parse_prometheus((FX / 'basalt_metrics.prom').read_text(encoding='utf-8'))
        self.assertIn('basalt_max_context_tokens', p)
        self.assertIn('basalt_gpu_memory_used_bytes', p)

    def test_png_is_valid(self):
        b = make_test_png(32, 16)
        self.assertEqual(b[:8], b'\x89PNG\r\n\x1a\n')
        i = b.index(b'IDAT'); n = struct.unpack('>I', b[i - 4:i])[0]
        self.assertEqual(len(zlib.decompress(b[i + 4:i + 4 + n])), 16 * (1 + 32 * 3))


class AutotuneAndBench(unittest.TestCase):
    def test_profiles_gate_behavior_changes_and_unknown_flags(self):
        flags = set(fixture_info()['flags'])
        opts, labels, skipped = autotune.profile_overrides('memory', flags)
        self.assertNotIn('kv', opts)
        self.assertTrue(any(s['option'] == 'kv' for s in skipped))
        opts2, labels2, _ = autotune.profile_overrides('memory', flags, allow_behavior_changes=True)
        self.assertEqual(opts2['kv'], 'int8')
        self.assertIn('behavior-changing', labels2['kv'])
        o3, _, sk3 = autotune.profile_overrides('generation', {'--port'})
        self.assertEqual(o3, {}); self.assertTrue(sk3)
        self.assertEqual(set(autotune.PROFILES), set(autotune.PROFILE_OPTIONS))
        self.assertEqual(autotune.classify_option('kv'), 'behavior-changing')
        self.assertEqual(autotune.classify_option('spec'), 'output-preserving')
        self.assertEqual(autotune.classify_option('threads'), 'unclassified')

    def test_bench_items_deterministic_and_checks(self):
        a, b = bench.build_items(1, 2000), bench.build_items(1, 2000)
        self.assertEqual([i['messages'] for i in a], [i['messages'] for i in b])
        self.assertEqual({i['kind'] for i in a}, set(bench.WORKLOADS))
        by = {i['id']: i for i in a}
        self.assertTrue(by['conv-arith']['check']('391', None))
        self.assertFalse(by['conv-arith']['check']('392', None))
        self.assertTrue(by['struct-person-0']['check'](json.dumps({'name': 'Maria Gonzalez', 'age': 34, 'city': 'Lisbon'}), None))
        class R:  # tool call result stand-in
            class T: name = 'add'; arguments = {'a': 1234, 'b': 5678}
            tool_calls = [T]
        self.assertTrue(by['tool-add']['check']('', R))
        code = by['long-needle']['messages'][0]['content'].split('passphrase is ')[1].split('.')[0]
        self.assertTrue(by['long-needle']['check'](code, None))


if __name__ == '__main__':
    unittest.main()
